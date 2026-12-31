"""旧资产命令缺税额时拒绝，不能反算或把未知补零。"""
from datetime import date, datetime
from decimal import Decimal
import pytest
from commands.base import dispatch
from commands.orders import UpdateAssetWithInvoice
from models import FixedAsset, Invoice
from errors import BusinessError


@pytest.mark.parametrize('rate', ['0.13', '0'])
def test_asset_amount_change_requires_explicit_tax_before_mutation(signed_db, rate):
    db = signed_db
    asset = FixedAsset(account_id=1, asset_code='虚构资产', name='虚构设备',
                       original_value_l1=113, useful_life_l3=60, start_date_l1=date(2026, 1, 1))
    db.add(asset)
    db.flush()
    invoice = Invoice(account_id=1, invoice_no='虚构票据', direction='in', invoice_type='ordinary', counterparty_name='虚构供应商',
                      related_order_type='fixed_asset', related_order_id=asset.id,
                      tax_rate_l1=Decimal(rate), tax_amount_l1=13, amount_with_tax_l1=113,
                      amount_without_tax_l1=100, issue_date_l1=datetime(2026, 1, 1), certification_status_l3='n_a', change_type_l1='normal', is_red_invoice=False, review_status_l1='not_required')
    db.add(invoice)
    db.flush()
    db.commit()
    with pytest.raises(BusinessError) as error:
        dispatch(UpdateAssetWithInvoice(account_id=1, asset_id=asset.id, original_value=226, operator="user"), db)
    assert error.value.data['field'] == 'tax_amount'
    assert asset.original_value_l1 == 113
    assert invoice.amount_with_tax_l1 == 113
    assert invoice.tax_amount_l1 == 13
