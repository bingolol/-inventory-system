"""盘点预演与正式回执应分开描述；预演不申请卡或落账。"""
import pytest

from models import Inventory, StockMove
from models_finance import AccountMove
from tests.integration.test_mcp_inventory_adjust_approve import mcp


@pytest.mark.parametrize("name,args,expected,wrong", [
    ("adjust_inventory", {"product_id": 1, "quantity": 3, "unit_cost": 22.37,
                          "adjust_date": "2026-03-04", "reason": "复盘确认盘盈"},
     "库存未调整", "库存已调整"),
    ("approve_inventory_adjustment", {"product_id": 1, "adj_id": 1, "disposition": "gain",
                                      "approve_date": "2026-03-05"},
     "尚未转销", "审批转销已完成"),
])
def test_inventory_preview_does_not_announce_success(mcp, name, args, expected, wrong):
    tools, db = mcp
    def snapshot():
        return tuple(db.query(row).count() for row in (Inventory, StockMove, AccountMove))

    begin = snapshot()
    preview = tools.TOOL_HANDLERS[name]({**args, "dry_run": True})
    assert preview["dry_run"] and expected in preview["accounting_hint"]
    assert wrong not in str(preview) and "先申请确认" in preview["message"]
    assert "不发确认卡" in preview["message"] and snapshot() == begin
    template = next(t for t in tools.TOOL_TEMPLATES if t["name"] == name)
    described = template["inputSchema"]["properties"]["dry_run"]["description"]
    assert preview["message"] == described and described in template["description"]
