"""账簿读侧：科目表余额、试算平衡、往来余额的取数入口，路由层不直接持有引擎。"""
from models_finance import LedgerAccount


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

    与 existing_ledger_id 的区别是它**会落库**（首次建账时创建 Ledger 与科目表）。
    展示层不得直调 finance_integration 的写原语，建账经本出口；命令层可直调原语。
    """
    from finance_integration import get_or_create_ledger_id

    return get_or_create_ledger_id(db, account_id)
