"""新公司起点已核实全零，不需要为过校验虚构一笔非零余额。"""
import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from tests.integration.test_mcp_ledger_and_flows import OPENING_FIELDS, mcp


def test_zero_start_can_skip_and_book_first_asset(client, mcp):
    tools, db = mcp
    h = make_headers("user", account_id=get_account_id())
    description = next(t["description"] for t in tools.TOOL_TEMPLATES if t["name"] == "create_opening_balance")
    assert "跳过" in description and "至少填一项非零" not in description

    for dry in (True, False):
        with pytest.raises(BusinessError) as caught:
            tools.create_opening_balance(dict(OPENING_FIELDS, dry_run=dry))
        assert caught.value.code == ErrorCode.VALIDATION_ERROR
        assert "跳过期初" in caught.value.data["details"]
        assert "虚填" in caught.value.ai_instruction
    response = client.post("/api/opening-balances", json=OPENING_FIELDS, headers=h)
    assert response.status_code == 422 and "跳过期初" in response.text
    db.expire_all()
    assert db.query(models.OpeningBalance).count() == db.query(models.AccountMove).count() == 0

    card = tools.create_fixed_asset({
        "name": "虚构办公打印机", "cost": 2400, "purchase_date": "2026-05-06",
        "category": "电子设备", "tax_rate": 0, "payment_method": "company",
        "salvage_rate": 0.05, "useful_life": 24,
    })
    assert card["ok"] and card["monthly_depreciation"] == 95
    db.expire_all()
    assert db.query(models.OpeningBalance).count() == 0
    assert db.query(models.FixedAsset).one().account_id == get_account_id()
    voucher = db.query(models.AccountMove).one()
    assert voucher.state == "posted"
    lines = {db.get(models.LedgerAccount, row.ledger_account_id).code:
             (row.debit_l2, row.credit_l2) for row in voucher.line_ids}
    assert lines == {"1601": (2400, 0), "2202": (0, 2400)}
