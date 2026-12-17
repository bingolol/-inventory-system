"""项目领用：重试和更正必须区分。只做未付款转售备货。"""
from decimal import Decimal

import models
import pytest
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from tests.integration.test_mcp_project_cost import (
    _key, _product_id, _project_id, _stocked_product, _supplier_id, mcp,
)


def test_issue_replay_verifies_original_project_and_stock_move(client, mcp):
    tools, db = mcp
    h = make_headers("user", account_id=get_account_id())
    a, b = _project_id(tools, "甲楼"), _project_id(tools, "乙楼")
    supplier = _supplier_id(tools, "领料测试供应商")
    x, y = _product_id(tools, "A", "接头"), _product_id(tools, "B", "转接器")
    for item in (x, y):
        _stocked_product(tools, supplier, item, 6, "17.35")

    def snapshot():
        db.expire_all()
        tables = (models.ProjectCostEntry, models.Inventory, models.StockMove,
                  models.AccountMove, models.AccountMoveLine, models.LedgerAccountBalance)
        return [db.execute(t.__table__.select().order_by(t.id)).all() for t in tables]

    url = "/api/projects/issues"
    facts = dict(project_id=a, product_id=x, quantity=2, issue_date="2026-06-03",
                 notes="三层", idempotency_key=_key("issue"))
    before = snapshot()
    for project in (a, b):
        p = tools.create_project_issue(dict(facts, project_id=project, dry_run=True))
        assert p["dry_run"] and p["project_id"] == project and snapshot() == before

    assert client.post(url, headers=h, json=facts).status_code == 200
    issued = snapshot()
    original = db.query(models.ProjectCostEntry).filter_by(
        account_id=get_account_id(), idempotency_key=facts["idempotency_key"]).one()
    assert original.project_id == a and original.amount_l1 == Decimal("34.70")
    for changed in (dict(project_id=b), dict(product_id=y), dict(quantity=3),
                    dict(issue_date="2026-06-04"), dict(notes="四层")):
        update = {**facts, **changed}
        for dry in (True, False):
            with pytest.raises(BusinessError) as error:
                tools.create_project_issue(dict(update, dry_run=dry))
            assert error.value.code == ErrorCode.DUPLICATE_ENTRY
            assert error.value.data["entry_id"] == original.id
            assert error.value.data["project_id"] == a
            assert "甲楼" in error.value.message and "乙楼" not in error.value.message
            assert "不要换键" in error.value.ai_instruction
            assert snapshot() == issued
        response = client.post(url, headers=h, json=update)
        assert response.status_code == 409 and "本次未更正" in response.text
        assert snapshot() == issued

    preview = tools.create_project_issue(dict(facts, dry_run=True))
    assert preview["already_recorded"] and preview["entry_id"] == original.id
    assert preview["voucher_ref"] == original.voucher_ref
    assert Decimal(str(preview["amount_with_tax"])) == Decimal("34.70")
    assert snapshot() == issued
    assert client.post(url, headers=h, json=facts).status_code == 200
    assert snapshot() == issued
    replay = tools.create_project_issue(facts)["result"]
    assert replay["data"]["idempotent_replay"] and replay["data"]["project_id"] == a
    assert replay["data"]["voucher_ref"] == original.voucher_ref and snapshot() == issued
