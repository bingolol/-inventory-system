"""AI 录账助手的摩擦修复。

四条判据，都落在助手真实看到的返回上：
1. 列表被 limit 截断时必须报 total/has_more，不能把「前 50 条」当成全部；
2. get_enums 可按组名取，避免每次拉全量 1.3 万字；未知组名给可用键名；
3. 固定资产建卡的缺值错误用中文字段名，原值非数值给明确错误；
4. 拼错工具名时给相近候选。
"""
import json

import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp, _set_account  # noqa: F401


@pytest.fixture
def mcp(authenticated_cash_mcp):
    """Use an authenticated host and its actual discovered ledger identity."""
    from mcp_server import tools

    _set_account()
    yield tools


def _create_expense(tools, index):
    return tools.create_expense({
        "category": "办公用品", "functional_category": "管理费用",
        "amount": 100 + index, "expense_date": "2026-12-01",
        "payment_method": "company", "description": f"截断探针 {index}",
    })


def test_list_tools_say_when_results_are_truncated(mcp):
    """55 条记录、limit=50：助手必须看到「还有 5 条没给」，不能报成共 50 笔。"""
    tools = mcp
    for index in range(55):
        _create_expense(tools, index)

    page = tools.list_expenses({"limit": 50})
    assert page["returned"] == 50
    assert page["total"] == 55
    assert page["has_more"] is True
    assert page["limit"] == 50

    complete = tools.list_expenses({"limit": 200})
    assert complete["returned"] == 55
    assert complete["total"] == 55
    assert complete["has_more"] is False


def test_get_enums_can_take_named_groups(mcp):
    """按组名只取需要的枚举；未知组名报错并列出可用键名。"""
    tools = mcp
    full = tools.get_enums({})
    subset = tools.get_enums({"names": ["payment_method"]})

    assert set(subset["values"]) == {"payment_method"}
    assert subset["labels"]["payment_method"]["company"] == "公司"
    assert len(json.dumps(subset, ensure_ascii=False)) < len(json.dumps(full, ensure_ascii=False)) // 20

    with pytest.raises(BusinessError) as raised:
        tools.get_enums({"names": ["not_an_enum"]})
    assert raised.value.code == ErrorCode.VALIDATION_ERROR
    assert "payment_method" in raised.value.action_data["options"]


def test_get_enums_accepts_field_names(mcp):
    """助手按字段名提问也要给答案：functional_category → expense_functional_categories。

    字段名与枚举组名不同名，HTTP 422 报错与这里用同一份映射（enums.FIELD_ENUM_ALIASES）。
    """
    out = mcp.get_enums({"names": ["functional_category", "payment_method"]})
    assert out["values"]["expense_functional_categories"] == [
        "销售费用", "管理费用", "财务费用", "税金及附加"]
    assert out["requested_as"] == {"functional_category": "expense_functional_categories"}


    # 同一组按字段名和组名各问一次，只返回一份
    mixed = mcp.get_enums({"names": ["functional_category", "expense_functional_categories"]})
    assert list(mixed["values"]) == ["expense_functional_categories"]


def test_get_enums_rejects_empty_names(mcp):
    with pytest.raises(BusinessError) as raised:
        mcp.get_enums({"names": []})
    assert raised.value.code == ErrorCode.VALIDATION_ERROR
    assert "names" in raised.value.message


def test_fixed_asset_missing_fields_use_chinese_labels(mcp):
    """助手看到的是「资产名称」，不是裸字段名 name。"""
    with pytest.raises(BusinessError) as raised:
        mcp.create_fixed_asset({})
    assert raised.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert "资产名称" in raised.value.message


def test_fixed_asset_rejects_non_numeric_cost(mcp):
    """cost 传字符串时不能再抛 TypeError；要落业务错误。"""
    with pytest.raises(BusinessError) as raised:
        mcp.create_fixed_asset({"name": "电脑", "cost": "abc",
                                "purchase_date": "2026-01-05"})
    assert raised.value.code == ErrorCode.VALIDATION_ERROR
    assert "资产原值必须是数值" in raised.value.message


def test_partner_balance_labels_read_as_sentences(mcp):
    """字段标签带括号，不再出现「对账起始日期 YYYY-MM-DD缺少取值」。"""
    with pytest.raises(BusinessError) as raised:
        mcp.list_partner_balances({"party_type": "customer"})
    assert "对账起始日期（YYYY-MM-DD）" in raised.value.message


def test_list_sale_orders_returns_rows_and_truncation(mcp):
    """销售单列表必须能返回行（曾读 SaleOrder.partner_id 而必崩），并说清是否截断。"""
    tools = mcp
    tools.setup_basic_data({"suppliers": ["回归供应商"]})
    tools.add_customer({"name": "回归客户"})
    # 服务类商品不结转成本，不必先建期初库存；这里只验证列表取数
    product_id = tools.add_product({"name": "回归商品", "sku": "REG-1", "category": "服务",
                                    "unit": "次", "track_inventory": False})["product"]["id"]
    for index in range(3):
        tools.create_sale_order_with_invoice({
            "customer_name": "回归客户", "sale_date": f"2026-04-0{index + 1}",
            "issue_date": f"2026-04-0{index + 1}", "invoice_no": f"REG-S-{index}",
            "invoice_type": "ordinary", "amount_with_tax": 101, "tax_amount": 1,
            "payment_method": "company",
            "items": [{"product_id": product_id, "quantity": 1,
                       "unit_price": 100, "tax_rate": 0.01}],
        })

    page = tools.list_sale_orders({"limit": 2})
    assert page["returned"] == 2 and page["total"] == 3 and page["has_more"] is True
    assert page["sale_orders"][0]["id"] > page["sale_orders"][1]["id"]
    assert page["sale_orders"][0]["customer_id"] is not None
    assert page["sale_orders"][0]["tax_amount"] == 1.0

    windowed = tools.list_sale_orders({"date_from": "2026-04-03", "date_to": "2026-04-03"})
    assert windowed["total"] == 1


def test_unknown_tool_suggests_close_names(mcp):
    assert "create_expense" in mcp.suggest_tool_names("creat_expense")
    assert mcp.suggest_tool_names("完全不相干的名字") == []


def test_recent_operations_order_by_time_not_cross_table_id(mcp, db, client):
    """「撤销刚才那笔」按发生时间选，不按跨表 id 大小选。

    三笔费用（id 1→3）之后再录一笔收款（id 1）：旧排序按 id 会把费用 #3
    当成最近一笔，撤销就撤错了对象。
    """
    from datetime import datetime, timedelta

    import models
    from factories import api_create_customer, api_create_product
    from tests.integration.test_cancel_cash_refund_476 import H, _new_paid_sale, _seed_opening

    tools = mcp
    product, _ = api_create_product(client, H, track_inventory=False)
    customer, _ = api_create_customer(client, H)
    bank = _seed_opening(client)
    for index in range(3):
        _create_expense(tools, index)
    _sale, receipt, _amount = _new_paid_sale(
        client, product_id=product, customer_id=customer, bank_id=bank)
    # Reorder only the timestamps of genuine posted documents in an isolated
    # historical snapshot; the actual receipt and its source remain valid.
    now = datetime.now() + timedelta(hours=1)
    receipt_log = db.query(models.OperationLog).filter_by(
        account_id=get_account_id(), entity_type="receipt", entity_id=receipt, operation="create").one()
    db.load_history(
        *[(db.get(models.Expense, expense_id), {"created_at": now - timedelta(seconds=10 - offset)})
          for offset, expense_id in enumerate((1, 2, 3))],
        (db.get(models.Receipt, receipt), {"created_at": now}),
        (receipt_log, {"created_at": now}),
    )

    operations = tools.list_recent_operations({"limit": 2})["operations"]
    assert operations[0]["type"] == "receipt"
    assert operations[0]["created_at"]

    target = tools.UNDO_LAST_OPERATION.prepare({})["target"]
    assert target["type"] == "receipt"
    assert target["id"] == receipt
