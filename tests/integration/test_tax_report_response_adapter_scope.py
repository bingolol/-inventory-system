"""The read-report endpoints return a number and a textual basis, not a declaration field."""
from decimal import Decimal

from factories import api_create_customer, api_create_product, api_create_sale
from helpers import make_headers


def test_month_and_quarter_vat_report_use_real_amount_and_text_on_same_source(client, db, fresh_tables):
    h=make_headers(account_id=1)
    customer,_=api_create_customer(client,h,name="合成税报收入客户")
    product,_=api_create_product(client,h,name="合成税报服务",track_inventory=False)
    api_create_sale(client,h,product,customer,unit_price="101.00",tax_rate=0.01,
                    business_date="2026-06-19",partner_id=customer,counterparty_name="合成税报收入客户")
    results=[]
    for path,params in (("/api/tax-report/monthly",{"year":2026,"month":6}),
                        ("/api/tax-report",{"year":2026,"quarter":2})):
        response=client.get(path,headers=h,params=params)
        assert response.status_code==200,response.text
        data=response.json()
        assert Decimal(str(data["output_tax_l1"]))>0
        assert Decimal(str(data["input_tax_l1"]))==0
        assert isinstance(data["tax_payable_basis"],str)
        assert Decimal(str(data["tax_payable"]))>=0
        assert "vat_payable_l1" not in data and "vat_payable_basis" not in data
        results.append(data)
    assert results[0]["output_tax_l1"]==results[1]["output_tax_l1"]
    assert results[0]["invoice_list"]==results[1]["invoice_list"]
