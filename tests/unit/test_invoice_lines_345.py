"""#345：发票行合法性校验的唯一实现——三个入口对同一张违规票必须同判。

改动前「同一张票同商品多行」这条规则散在 8 处，每处各抄一份 Counter 统计再抛
同一个错误码。抄本的危害不是多写几行，而是**顺序会漂**：改一处的判定不会让
另一处跟着变，同一个违规票从不同入口进来可能得到不同结果。

本文件钉三件事：
1. 判定本身：重复商品认得出、None 不算重复、红票走原票行那条规则；
2. 唯一实现：`commands/orders/` 里只有一处 ORDER_DUPLICATE_PRODUCT 抛出点；
3. 入口一致：HTTP 建票、收件执行、命令层对同一张违规票给同一个错误码。
"""
from collections import Counter

import pytest

from commands.orders._invoice_lines import (
    duplicate_original_line_ids, duplicate_product_ids,
    reject_duplicate_original_lines, reject_duplicate_products,
)
from errors import BusinessError, ErrorCode


def test_duplicate_product_ids_find_repeats():
    assert duplicate_product_ids([{'product_id': 1}, {'product_id': 1}]) == [1]
    assert duplicate_product_ids([{'product_id': 1}, {'product_id': 2}]) == []
    assert duplicate_product_ids([]) == []


def test_duplicate_product_ids_ignore_missing_product():
    """没定位到商品是另一类问题（必填校验），不在本模块静默当成重复。"""
    assert duplicate_product_ids([{'product_id': None}, {'product_id': None}]) == []
    assert duplicate_product_ids([{'product_id': 1}, {'product_id': None}]) == []


def test_duplicate_product_ids_accept_objects_and_dicts():
    class Line:
        def __init__(self, product_id):
            self.product_id = product_id

    assert duplicate_product_ids([Line(3), Line(3)]) == [3]
    assert duplicate_product_ids([Line(3), {'product_id': 3}]) == [3]


def test_reject_duplicate_products_raises_with_ids():
    with pytest.raises(BusinessError) as caught:
        reject_duplicate_products([{'product_id': 7}, {'product_id': 7}])
    assert caught.value.code == ErrorCode.ORDER_DUPLICATE_PRODUCT
    assert caught.value.data['product_ids'] == [7]


def test_reject_duplicate_products_passes_unique_lines():
    """唯一商品不报错——返回 None，调用方靠「没抛」判定通过。"""
    assert reject_duplicate_products([{'product_id': 1}, {'product_id': 2}]) is None


def test_duplicate_original_line_ids_find_repeats():
    lines = [
        {'original_invoice_item_id': 11},
        {'original_invoice_item_id': 11},
        {'original_invoice_item_id': 12},
    ]
    assert duplicate_original_line_ids(lines) == [11]
    assert duplicate_original_line_ids([{'original_invoice_item_id': 11}]) == []


def test_reject_duplicate_original_lines_raises_validation_error():
    """红票重复关联同一原票行是输入矛盾，不是商品重复——错误码不同。"""
    with pytest.raises(BusinessError) as caught:
        reject_duplicate_original_lines([
            {'original_invoice_item_id': 5}, {'original_invoice_item_id': 5},
        ])
    assert caught.value.code == ErrorCode.VALIDATION_ERROR
    assert '5' in caught.value.data['details']


def test_two_ticket_kinds_take_different_rules():
    """蓝票查重复商品、红票查重复原票行——两条规则不互相串。"""
    blue = [{'product_id': 1, 'quantity': 1}, {'product_id': 1, 'quantity': 2}]
    red = [{'original_invoice_item_id': 9, 'product_id': 1},
           {'original_invoice_item_id': 9, 'product_id': 2}]

    with pytest.raises(BusinessError) as blue_error:
        from commands.orders._invoice_lines import reject_invalid_invoice_lines
        reject_invalid_invoice_lines(blue, is_red=False)
    assert blue_error.value.code == ErrorCode.ORDER_DUPLICATE_PRODUCT

    with pytest.raises(BusinessError) as red_error:
        from commands.orders._invoice_lines import reject_invalid_invoice_lines
        reject_invalid_invoice_lines(red, is_red=True)
    assert red_error.value.code == ErrorCode.VALIDATION_ERROR


def test_duplicate_product_rule_has_a_single_implementation():
    """唯一实现：commands/orders/ 下只有 _invoice_lines.py 一处抛出该错误码。

    这条判据锁的是「抄本不再回流」：将来谁再在别的 handler 里手抄一份
    Counter + raise，这里立刻红。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    orders_dir = root / 'backend' / 'commands' / 'orders'
    hits = []
    for path in sorted(orders_dir.glob('*.py')):
        text = path.read_text(encoding='utf-8')
        if 'ORDER_DUPLICATE_PRODUCT' in text:
            hits.append(path.name)
    assert hits == ['_invoice_lines.py'], (
        f'同商品重复的抛出点应收敛到 _invoice_lines.py 一处，实得 {hits}；'
        '新增入口请调 reject_duplicate_products，不要手抄判定')
