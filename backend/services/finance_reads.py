"""账簿读侧：科目表余额、试算平衡、往来余额的取数入口，路由层不直接持有引擎。"""
from models_finance import LedgerAccount


def existing_ledger(db, account_id: int):
    """按永久身份读取已核实的总账，不创建账簿。"""
    from finance_integration import get_existing_ledger

    return get_existing_ledger(db, account_id)


def existing_ledger_id(db, account_id: int):
    from finance_integration import get_existing_ledger_id

    return get_existing_ledger_id(db, account_id)


def account_balances(db, account_id: int):
    """科目表（扁平，按编码排序）+ 每科目实时余额；无账本时返回 None。

    返回 [(id, code, name, account_type, parent_id, is_leaf, is_active, balance), ...]
    """
    ledger_id = existing_ledger_id(db, account_id)
    if ledger_id is None:
        return None
    from engine_ledger import LedgerEngine

    ledger_engine = LedgerEngine(db)
    accounts = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id,
    ).order_by(LedgerAccount.code).all()
    return [
        (acct.id, acct.code, acct.name, acct.account_type, acct.parent_id,
         acct.is_leaf, acct.is_active, ledger_engine.get_balance(acct.id))
        for acct in accounts
    ]


def trial_balance(db, account_id: int, date: str):
    """试算平衡表结果 dict；无账本时返回 None。"""
    ledger_id = existing_ledger_id(db, account_id)
    if ledger_id is None:
        return None
    from engine_ledger import LedgerEngine

    return LedgerEngine(db).get_trial_balance(ledger_id, date)


def partner_balance_aging(db, account_id: int, partner_id: int, partner_type: str,
                          account_type: str, as_of: str):
    """往来余额与账龄 (balance, aging)。"""
    from engine_receivable import ReceivableEngine

    engine = ReceivableEngine(db)
    balance = engine.get_partner_balance(
        partner_id, partner_type, account_type=account_type, as_of=as_of,
    )
    aging = engine.get_aging_report(
        partner_id, partner_type, as_of_date=as_of, account_type=account_type,
    )
    return balance, aging


def ensure_ledger_id(db, account_id: int):
    """建账入口：确保账本存在并返回 ledger_id（幂等）。

    正常业务只读检查已有永久GL和标准科目，不再隐式建账。
    显式新账套命令或严格离线维护负责初始化。
    """
    from finance_integration import get_or_create_ledger_id

    return get_or_create_ledger_id(db, account_id)


def return_documents(db, account_id, wanted):
    """仅返回与凭证唯一对应的同账簿退货单。无反向关联时排除同号发票。"""
    import models
    from models_finance import AccountMove
    from operation_result import EntityType

    for kind, doc, party, party_id in (
        (EntityType.PURCHASE_RETURN, models.PurchaseReturn, models.Supplier,
         models.PurchaseReturn.supplier_id),
        (EntityType.SALE_RETURN, models.SaleReturn, models.Customer,
         models.SaleReturn.customer_id),
    ):
        ids = wanted.get(kind.value)
        if not ids:
            continue
        ledger_id = existing_ledger_id(db, account_id)
        rows = db.query(doc.id, doc.return_no, doc.return_date_l1, party.name, AccountMove.id).select_from(
            doc).join(AccountMove, (AccountMove.ledger_id == doc.ledger_id)
                      & (AccountMove.source_type == kind.value) & (AccountMove.source_id == doc.id)
                      & AccountMove.is_reversal.is_(False)).outerjoin(
            party, (party_id == party.id) & (party.account_id == account_id)).outerjoin(
            models.Invoice, (models.Invoice.account_id == account_id) & (models.Invoice.id == doc.id)
        ).filter(doc.ledger_id == ledger_id, doc.id.in_(ids),
                 (doc.move_id == AccountMove.id) |
                 (doc.move_id.is_(None) & models.Invoice.id.is_(None)))
        by_id = {}
        for row in rows:
            by_id[row[0]] = None if row[0] in by_id else row
        for row in by_id.values():
            if row is not None:
                yield kind.value, row
