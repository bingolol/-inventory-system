"""收付款「是否已冲红」的唯一判定。

收付款表没有 is_reversed 列：冲红不翻标记，而是落一张同账本的反向单
（负数金额 + 固定描述「冲销收款 #{原id}」/「冲销付款 #{原id}」，由
commands/reversal_ops 写入）。判定必须回查这张反向单，不能读不存在的列，
也不能按余额或状态猜。
"""
from typing import Any

from models import Payment, Receipt
from utils import to_decimal


def reversed_ids(db: Any, model, account_id: int, ids) -> set[int]:
    """同一账本同类原单中，哪些已有冲销记录。按页查，避免逐笔查库。"""
    label = {Receipt: "冲销收款", Payment: "冲销付款"}[model]
    originals = {f"{label} #{row_id}": row_id for row_id in ids}
    if not originals:
        return set()
    mirrors = db.query(model.description).filter(
        model.account_id == account_id,
        model.amount_l1 < 0,
        model.description.in_(originals.keys()),
    )
    return {originals[description] for (description,) in mirrors}


def receipt_is_reversed(db: Any, receipt: Receipt) -> bool:
    """这笔收款是否已有对应的冲红反向收款。"""
    return receipt.id in reversed_ids(db, Receipt, receipt.account_id, [receipt.id])


def payment_is_reversed(db: Any, payment: Payment) -> bool:
    """这笔付款是否已有对应的冲红反向付款。"""
    return payment.id in reversed_ids(db, Payment, payment.account_id, [payment.id])


def original_reversal_business_date(db, *, model, account_id, record_id, date_attr, is_reversed):
    """红冲命令的入账日期：记回原单日期所在月。

    找不到原单或已冲红时不取日期：原样重试返回首次冲红结果，不因后来月结被拒。
    """
    record = db.query(model).filter(
        model.id == record_id,
        model.account_id == account_id,
    ).first()
    if record is None or to_decimal(record.amount_l1) <= 0 or is_reversed(db, record):
        return None
    return getattr(record, date_attr)
