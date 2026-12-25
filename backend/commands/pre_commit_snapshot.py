"""写入提交前检查的出口层快照读取。

受影响对象的库存与银行 L4 缓存只在这里读取，交给服务层与 L2 流水/总账核对；
服务层不直接读 L4 列。范围限定为本次事务受影响对象，不扫全账。
"""
from sqlalchemy.orm import Session

from lineage import reads
from models import BankAccount, BankTransaction, Inventory


@reads(Inventory.quantity_l4)
@reads(Inventory.total_value_l4)
@reads(BankAccount.balance_l4)
@reads(BankTransaction.balance_after_l4)
def read_affected_l4_snapshot(db: Session, affected: dict) -> dict:
    account_id = affected.get("account_id")
    product_ids = affected.get("products") or []
    bank_ids = affected.get("bank_accounts") or []

    inventory_snapshot = {}
    if account_id is not None and product_ids:
        rows = db.query(Inventory).filter(
            Inventory.account_id == account_id,
            Inventory.product_id.in_(product_ids),
        ).all()
        inventory_snapshot = {
            row.product_id: {
                "quantity": row.quantity_l4,
                "total_value": row.total_value_l4,
            }
            for row in rows
        }

    bank_snapshot = {}
    bank_tx_snapshot = {}
    if account_id is not None and bank_ids:
        rows = db.query(BankAccount).filter(
            BankAccount.account_id == account_id,
            BankAccount.id.in_(bank_ids),
        ).all()
        bank_snapshot = {row.id: row.balance_l4 for row in rows}
        tx_rows = db.query(BankTransaction).filter(
            BankTransaction.account_id == account_id,
            BankTransaction.bank_account_id.in_(bank_ids),
        ).order_by(BankTransaction.id.asc()).all()
        for tx in tx_rows:
            bank_tx_snapshot.setdefault(tx.bank_account_id, []).append({
                "id": tx.id,
                "type": tx.transaction_type,
                "amount": tx.amount_l1,
                "balance_after": tx.balance_after_l4,
            })

    return {
        "inventory": inventory_snapshot,
        "bank_balances": bank_snapshot,
        "bank_transactions": bank_tx_snapshot,
    }
