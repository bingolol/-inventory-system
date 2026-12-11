"""收付款「是否已冲红」的唯一判定。

收付款表没有 is_reversed 列：冲红不翻标记，而是落一张同账本的反向单
（负数金额 + 固定描述「冲销收款 #{原id}」/「冲销付款 #{原id}」，由
commands/reversal_ops 写入）。判定必须回查这张反向单，不能读不存在的列，
也不能按余额或状态猜。
"""
from typing import Any

from models import Payment, Receipt


def _has_reversal(db: Any, model, original, label: str) -> bool:
    return db.query(model.id).filter(
        model.account_id == original.account_id,
        model.amount_l1 < 0,
        model.description == f"{label} #{original.id}",
    ).first() is not None


def receipt_is_reversed(db: Any, receipt: Receipt) -> bool:
    """这笔收款是否已有对应的冲红反向收款。"""
    return _has_reversal(db, Receipt, receipt, "冲销收款")


def payment_is_reversed(db: Any, payment: Payment) -> bool:
    """这笔付款是否已有对应的冲红反向付款。"""
    return _has_reversal(db, Payment, payment, "冲销付款")
