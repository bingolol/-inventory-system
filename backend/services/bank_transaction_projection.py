"""Read-only bank transaction response assembly; depends on balance and source facts, never the reverse."""
from typing import Optional

from sqlalchemy.orm import Session

from models import BankTransaction
from services.bank_balance import BankBalanceView, compute_bank_balances
from services.bank_source import resolve_bank_sources


# 余额四字段由计算结果填，其余字段按 schema 自己的别名从流水行取，不在这里手抄第二份映射
_BALANCE_FIELDS = frozenset({
    "balance_after", "balance_status", "balance_basis", "balance_order_basis",
})


def transaction_payload(db: Session, account_id: int, tx: BankTransaction,
                        view: Optional[BankBalanceView] = None,
                        authority: Optional[dict] = None) -> dict:
    """银行流水响应载荷的唯一装配入口：列表与创建后共用，余额不透传录入顺序缓存。

    传入 view 可复用整页一次算好的结果；不传就按该流水所属账户现算。
    最终的 schema 校验留在出口层（routers/commands），序列化失败仍走语义化出口。
    """
    from schemas.bank import BankTransactionOut

    if view is None:
        view = compute_bank_balances(db, account_id, tx.bank_account_id)
    data = {name: getattr(tx, field.validation_alias or name)
            for name, field in BankTransactionOut.model_fields.items()
            if name not in _BALANCE_FIELDS and name != "source_authority"}
    data.update(view.row_fields(tx.id))
    if authority is None:
        authority = resolve_bank_sources(db, account_id, [tx])[tx.id]
    data["source_authority"] = authority
    return data
