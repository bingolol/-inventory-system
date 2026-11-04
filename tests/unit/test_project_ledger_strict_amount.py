"""#167 归集台账的严格读法：真相源缺值即拒绝，不用 0 或别的字段顶替（G-40 / AP-7.3）。

project_cost_entries.amount_l1、project_cost_transfers.amount_l1 与结转明细行的
amount_l1 都是 NOT NULL 列——库里造不出缺值行，所以判据用替身对象钉住：
台账的取数函数遇到 None 必须抛 TRUTH_SOURCE_FIELD_MISSING，而不是把空值当 0 计入合计。
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from errors import BusinessError, ErrorCode
from routers.projects import (
    _entry_amount_strict, _entry_row, _strict_amount, _transfer_row,
)

PROJECT = SimpleNamespace(id=1, name='联通硬件项目', status='active')


def _entry(**overrides):
    base = {
        'id': 7, 'entry_type': 'outsource_services', 'amount_l1': Decimal('88.00'),
        'source_type': None, 'source_id': None, 'voucher_ref': None, 'notes': '',
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _item(**overrides):
    base = {
        'id': 3, 'project_cost_entry_id': 7, 'amount_l1': Decimal('88.00'),
        'cost_entry': SimpleNamespace(entry_type='outsource_services'),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _batch(**overrides):
    base = {
        'id': 2, 'amount_l1': Decimal('88.00'), 'entry_count': 1, 'status': 'posted',
        'transfer_date': None, 'voucher_ref': 11, 'notes': '', 'items': [_item()],
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_strict_amount_returns_value_and_refuses_none():
    assert _strict_amount(Decimal('12.34'), 'x.amount_l1', '金额') == Decimal('12.34')
    with pytest.raises(BusinessError) as failure:
        _strict_amount(None, 'x.amount_l1', '归集金额')
    error = failure.value
    assert error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert error.data == {'field': 'x.amount_l1', 'field_label': '归集金额'}


def test_entry_amount_strict_names_the_offending_row():
    with pytest.raises(BusinessError) as failure:
        _entry_amount_strict(_entry(amount_l1=None), PROJECT.name)
    error = failure.value
    assert error.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert error.data['field'] == 'project_cost_entry.amount_l1'
    assert '归集行 ID=7' in error.data['field_label']


def test_entry_row_refuses_missing_amount_instead_of_zeroing():
    with pytest.raises(BusinessError) as failure:
        _entry_row(_entry(amount_l1=None), PROJECT, {}, {}, {})
    assert failure.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING

    row = _entry_row(_entry(), PROJECT, {}, {}, {})
    assert row['amount'] == 88.0
    assert row['transferred'] is False
    assert row['source'] is None
    assert row['source_label'] is None
    assert row['advance_no'] is None


def test_entry_row_keeps_source_pair_and_advance_number():
    entry = _entry(source_type='personal_advance', source_id=12, voucher_ref=5)
    row = _entry_row(entry, PROJECT, {}, {12: 'PA2026-06-0007'}, {5: '2026-06-05'})
    assert row['source'] == {'source_type': 'personal_advance', 'source_id': '12'}
    assert row['advance_no'] == 'PA2026-06-0007'
    assert row['source_label'] == '个人垫付单 PA2026-06-0007'
    assert row['voucher_date'] == '2026-06-05'

    # 有类型没标识＝假链接，宁可不给来源也不发一条查不回的引用
    half = _entry(source_type='personal_advance', source_id=None)
    assert _entry_row(half, PROJECT, {}, {}, {})['source'] is None


def test_transfer_row_refuses_missing_batch_or_item_amount():
    for batch, field in (
        (_batch(amount_l1=None), 'project_cost_transfer.amount_l1'),
        (_batch(items=[_item(amount_l1=None)]), 'project_cost_transfer_item.amount_l1'),
    ):
        with pytest.raises(BusinessError) as failure:
            _transfer_row(batch, PROJECT)
        assert failure.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert failure.value.data['field'] == field

    row = _transfer_row(_batch(), PROJECT)
    assert row['amount'] == 88.0
    assert row['entries'] == [{'entry_id': 7, 'entry_type': 'outsource_services',
                               'amount': 88.0}]
