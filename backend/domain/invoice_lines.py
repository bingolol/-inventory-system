"""发票行合法性校验——「同一张票同商品多行」这条规则的唯一实现。

这条规则是承重的（BR-37：应用层先拒，顺序在票号唯一之后、金额/税率身份之前），
但它的判定曾散在 8 处：每个入口各抄一份 Counter 统计再抛同一个错误码。
抄本的后果不是「多写几行」，而是**顺序会漂**——改一处的判定条件不会让另一处跟着变，
于是同一个违规票从不同入口进来可能得到不同结果。

本模块把三件事收进一处：
1. 重复商品的判定与错误构造（`duplicate_product_ids` / `reject_duplicate_products`）；
2. 「蓝票才校验行、红票按原票行关联」这个分流（`reject_duplicate_original_lines`）；
3. 顺序约定：调用方在**票号唯一之后、金额与税率身份之前**调用本模块。

不负责的事（留在调用方或各自领域）：
- 行金额与税率的身份校验（`AccountingEngine.validate_invoice_line_amounts`）；
- 红票的复核、期间、认证判定（`services/red_invoice`）；
- 商品是否存在、是否启用（各自仓储）。
"""

from collections import Counter

from errors import BusinessError, ErrorCode


def duplicate_product_ids(items) -> list:
    """同一张票里出现多次的商品 id；没有重复时返回空列表。

    items 只需带 product_id（dict 或对象皆可）；None 不算重复——
    「没定位到商品」是另一类问题，由调用方的必填校验负责，不在本模块静默吞掉。
    """
    ids = [_product_id(item) for item in items or ()]
    counts = Counter(pid for pid in ids if pid is not None)
    return [pid for pid, count in counts.items() if count > 1]


def reject_duplicate_products(items) -> None:
    """同一张票同商品多行：拒绝并指出是哪几个商品。

    蓝票的规则是「一张票一个商品一行」：多行必须合并，否则行金额与税额的分摊
    无法唯一确定。红票不适用（它按原票行一一关联）。
    """
    duplicates = duplicate_product_ids(items)
    if duplicates:
        raise BusinessError(
            code=ErrorCode.ORDER_DUPLICATE_PRODUCT,
            data={"product_ids": duplicates},
        )


def duplicate_original_line_ids(items) -> list:
    """红票里重复关联同一原票行的 id；没有重复时返回空列表。"""
    linked = [_original_item_id(item) for item in items or ()]
    counts = Counter(oid for oid in linked if oid is not None)
    return [oid for oid, count in counts.items() if count > 1]


def reject_duplicate_original_lines(items) -> None:
    """红票重复关联同一原票行：拒绝。

    红票按原票行冲减，一行原票行只能被一条红票行对应；重复关联会让冲减额
    变成两倍而不报错。
    """
    duplicated = duplicate_original_line_ids(items)
    if duplicated:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"红字发票重复关联同一原票行: {duplicated}"},
        )


def reject_invalid_invoice_lines(items, *, is_red: bool) -> None:
    """按票种分流校验行合法性：蓝票查重复商品，红票查重复原票行。

    这是「一张票的行怎么算合法」的入口；调用方不需要知道两条规则的区别，
    只需要在票号唯一之后、金额校验之前调用一次。
    """
    if is_red:
        reject_duplicate_original_lines(items)
    else:
        reject_duplicate_products(items)


def _product_id(item):
    if isinstance(item, dict):
        return item.get('product_id')
    return getattr(item, 'product_id', None)


def _original_item_id(item):
    if isinstance(item, dict):
        return item.get('original_invoice_item_id')
    return getattr(item, 'original_invoice_item_id', None)
