"""附加税缴款借方行不能丢掉 0.01 元分项。"""
from decimal import Decimal

from services.tax_payment_lines import derive_tax_debit_lines


def test_one_cent_surcharge_component_is_payable():
    lines = derive_tax_debit_lines(
        'surcharge', Decimal('0.01'),
        surcharge_components=[('222110', Decimal('0.01'))],
    )
    assert [(line['account_code'], line['amount']) for line in lines] == [
        ('222110', Decimal('0.01')),
    ]


def test_multiple_one_cent_components_keep_total():
    lines = derive_tax_debit_lines(
        'surcharge', Decimal('0.02'),
        surcharge_components=[('222110', Decimal('0.01')), ('222111', Decimal('0.01'))],
    )
    assert sum(line['amount'] for line in lines) == Decimal('0.02')


def test_zero_component_is_still_skipped():
    lines = derive_tax_debit_lines(
        'surcharge', Decimal('0.01'),
        surcharge_components=[('222110', Decimal('0.01')), ('222111', Decimal('0'))],
    )
    assert [line['account_code'] for line in lines] == ['222110']
